#!/usr/bin/env python3
"""Convierte los metadatos de publicación del repo de Horacio a `paquete.json` (una sola vez).

No es una herramienta MCP: se corre a mano. Lee los cuatro formatos que usan hoy los scripts del
repo y arma un `paquete.json` por video (esquema en docs/paquete.md):

- `metadata_md`: `<slug>/metadata.md` de las series (tabla `| es-419 | título |`,
  `## Descripción (idioma)` con bloque de código, `## Etiquetas`), el que leen los `subir*.py`.
- `catamarca`: `EP-xx-yy_*/metadata.json` (title_es/en, desc_es/en, chapters, tags, hashtags).
- `upload_md`: `upload/upload-metadata.md` (y las hojas `upload/P<n>/metadata.md`), en sus tres
  variantes: `## Parte N` con `### Título (ES)`, secciones numeradas `## 1. Title (ES)` y
  `## P1` con `### Español` / `**Título:**`.
- `lote1`: `SHORTS` de `lote1_textos.py` (se lee con `ast.literal_eval`, nunca se ejecuta).

Por defecto es una VISTA PREVIA: muestra cada paquete, el diff contra un `paquete.json` que ya
exista y la revisión contra [estandar], y no escribe nada. `--escribir` escribe los paquetes
nuevos; uno existente solo se pisa con `--pisar`. Nunca borra ni modifica los originales.

    uv run python scripts/convertir_paquetes.py                    # vista previa de todo
    uv run python scripts/convertir_paquetes.py --resumen          # solo conteos y faltantes
    uv run python scripts/convertir_paquetes.py --formato catamarca --resumen
    uv run python scripts/convertir_paquetes.py --escribir [--pisar] [rutas ...]
"""

from __future__ import annotations

import argparse
import ast
import difflib
import json
import os
import re
import sys
import tempfile
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from youtube_studio_mcp.config import Config, Miniaturas
from youtube_studio_mcp.local.horacio import IDIOMAS, idioma_de_archivo
from youtube_studio_mcp.paquete import NOMBRE, Paquete, capitulos_de, formatear, revisar_paquete

FORMATOS = ("metadata_md", "catamarca", "upload_md", "lote1")
IGNORAR = {".claude", "99_temporales", "_revisar", ".venv", ".git", "node_modules"}
SUFIJOS = {"es-419": "ES", "en-US": "EN", "pt-BR": "PT-BR", "ar": "AR"}
TRADUCCIONES = ("en-US", "pt-BR", "ar")
_PARENTESIS = re.compile(r"\((ES|EN|PT-BR|AR)\)", re.I)
_CAMPO_IDIOMA = {"ES": "es-419", "EN": "en-US", "PT-BR": "pt-BR", "AR": "ar"}
_SECCION_IDIOMA = {
    "español": "es-419",
    "english": "en-US",
    "português": "pt-BR",
    "portugues": "pt-BR",
}


class ErrorDeConversion(Exception):
    pass


@dataclass
class Conversion:
    formato: str
    origen: Path
    destino: Path  # ruta del paquete.json a escribir
    paquete: dict[str, Any]
    notas: list[str] = field(default_factory=list)


# --------------------------------------------------------------------------------------------
# Utilidades


def _ignorado(ruta: Path, raiz: Path) -> bool:
    try:
        partes = ruta.relative_to(raiz).parts
    except ValueError:
        return True
    return any(p in IGNORAR for p in partes)


def _rel(ruta: Path, desde: Path) -> str:
    return os.path.relpath(ruta, desde)


def _caps_texto(capitulos: list[tuple[int, str]]) -> str:
    return "\n".join(f"{formatear(s)} {t}" for s, t in capitulos)


def _capitulos_lista(capitulos: list[tuple[int, str]]) -> list[dict[str, str]]:
    return [{"t": formatear(s), "titulo": t} for s, t in capitulos]


def _tags(texto: str) -> list[str]:
    return [
        t.strip().strip("`") for t in texto.replace("\n", ",").split(",") if t.strip().strip("`")
    ]


def _subtitulos(carpeta: Path, raiz_nombre: str | None, destino: Path) -> dict[str, str]:
    """`.srt` con sufijo de idioma en `carpeta`. Con `raiz_nombre`, solo los de esa raíz; sin
    ella, el grupo con más idiomas."""
    grupos: dict[str, dict[str, Path]] = {}
    for p in sorted(carpeta.glob("*.srt")) if carpeta.is_dir() else []:
        par = idioma_de_archivo(p.name)
        if par:
            grupos.setdefault(par[0], {}).setdefault(par[1], p)
    if raiz_nombre is not None:
        elegido = grupos.get(raiz_nombre, {})
    elif grupos:
        elegido = grupos[max(grupos, key=lambda r: (len(grupos[r]), -len(r)))]
    else:
        elegido = {}
    return {i: _rel(p, destino.parent) for i, p in sorted(elegido.items())}


def _origen(formato: str, archivo: Path, raiz: Path, notas: list[str]) -> dict[str, Any]:
    return {
        "formato": formato,
        "archivo": archivo.relative_to(raiz).as_posix()
        if archivo.is_relative_to(raiz)
        else str(archivo),
        "convertido": datetime.now(UTC).isoformat(timespec="seconds"),
        "notas": notas,
    }


def _armar(datos: dict[str, Any]) -> dict[str, Any]:
    """Valida la forma con el esquema real y devuelve el JSON normalizado."""
    return Paquete.model_validate(datos).model_dump(mode="json", exclude_none=True)


# --------------------------------------------------------------------------------------------
# 1. metadata.md de las series


def desde_metadata_md(md: Path, raiz: Path) -> Conversion:
    carpeta = md.parent
    slug = carpeta.name
    texto = md.read_text(encoding="utf-8")
    titulos = dict(re.findall(r"^\| (es-419|en-US|pt-BR|ar) \| (.+?) \|$", texto, re.M))
    descs = dict(re.findall(r"^## Descripción \((.+?)\)\n\n```\n(.*?)\n```", texto, re.M | re.S))
    if "es-419" not in titulos or "es-419" not in descs:
        raise ErrorDeConversion(f"{md}: no tiene la tabla de títulos o la descripción es-419.")
    notas: list[str] = []
    m = re.search(r"^## Etiquetas\n\n```\n(.*?)\n```", texto, re.M | re.S)
    tags = _tags(m.group(1)) if m else []
    if not m:
        notas.append("No hay sección ## Etiquetas.")
    m = re.search(r"Categoría: .*?\((\d+)\)", texto)
    categoria = m.group(1) if m else "27"
    if not m:
        notas.append("No dice la categoría: se usa 27.")
    para_ninos = bool(re.search(r"(?<!No )[Ee]s contenido para niños", texto))
    destino = carpeta / NOMBRE
    video = carpeta / f"{slug}.mp4"
    if not video.is_file():
        otros = sorted(carpeta.glob("*.mp4"))
        video = otros[0] if otros else None
        if video is None:
            notas.append(
                "No hay .mp4 en la carpeta (¿archivado?): sirve para adoptar, no para subir."
            )
    mini = carpeta / "miniatura" / "final" / f"{slug}-miniatura-v2.jpg"
    if not mini.is_file():
        m = re.search(r"\| Miniatura \(es\) \| `([^`]+)`", texto)
        mini = carpeta / m.group(1) if m else None
        if mini is None or not mini.is_file():
            notas.append("No encontré la miniatura en español.")
            mini = None
    m = re.search(r"Lista: \*(.+?)\*", texto)
    lista = {"titulo": m.group(1).strip()} if m else None
    if lista:
        notas.append(
            "La descripción de la lista vive en el subir.py de la serie: completala a mano."
        )
    caps = capitulos_de(descs["es-419"])
    datos = {
        "video": _rel(video, carpeta) if video else None,
        "title": titulos["es-419"],
        "description": descs["es-419"],
        "chapters": _capitulos_lista(caps),
        "tags": tags,
        "category": categoria,
        "default_language": "es-419",
        "localizations": {
            i: {"title": titulos[i], "description": descs[i]}
            for i in TRADUCCIONES
            if i in titulos and i in descs
        },
        "subtitles": _subtitulos(carpeta, slug, destino),
        "thumbnail": _rel(mini, carpeta) if mini else None,
        "playlist": lista,
        "made_for_kids": para_ninos,
        "source": _origen("metadata_md", md, raiz, notas),
    }
    return Conversion("metadata_md", md, destino, _armar(datos), notas)


# --------------------------------------------------------------------------------------------
# 2. Catamarca metadata.json


def _con_capitulos(
    desc: str, caps: list[tuple[int, str]], encabezado: str, notas: list[str], idioma: str
) -> str:
    propios = capitulos_de(desc)
    if propios:
        if caps and [s for s, _ in propios] != [s for s, _ in caps]:
            notas.append(
                f"La descripción {idioma} trae otros tiempos que `chapters`; "
                "quedan los de la descripción."
            )
        return desc
    if not caps:
        return desc
    return f"{desc.rstrip()}\n\n{encabezado}\n{_caps_texto(caps)}"


def _caps_json(lista: Any) -> list[tuple[int, str]]:
    salida = []
    for c in lista if isinstance(lista, list) else []:
        if isinstance(c, dict) and c.get("t") is not None and c.get("titulo"):
            salida.extend(capitulos_de(f"{c['t']} {c['titulo']}"))
    return salida


def desde_catamarca(meta: Path, raiz: Path) -> Conversion:
    carpeta = meta.parent
    datos_json = json.loads(meta.read_text(encoding="utf-8"))
    if not isinstance(datos_json, dict) or not datos_json.get("title_es"):
        raise ErrorDeConversion(f"{meta}: no tiene title_es (¿es un metadata.json de episodio?).")
    notas: list[str] = []
    caps = _caps_json(datos_json.get("chapters"))
    caps_en = _caps_json(datos_json.get("chapters_en"))
    desc_es = _con_capitulos(datos_json.get("desc_es", ""), caps, "Capítulos:", notas, "es-419")
    hashtags = [h for h in datos_json.get("hashtags") or [] if isinstance(h, str)]
    if hashtags and not any(h in desc_es for h in hashtags):
        desc_es = f"{desc_es.rstrip()}\n\n{' '.join(hashtags)}"
        notas.append("Se agregaron los hashtags al final de la descripción en español.")
    locs = {}
    if datos_json.get("title_en") and datos_json.get("desc_en"):
        desc_en = datos_json["desc_en"]
        if not capitulos_de(desc_en) and caps and not caps_en:
            notas.append(
                "No hay chapters_en: la descripción en-US queda sin capítulos (traducilos)."
            )
        desc_en = _con_capitulos(desc_en, caps_en, "Chapters:", notas, "en-US")
        locs["en-US"] = {"title": datos_json["title_en"], "description": desc_en}
    else:
        notas.append("No hay título o descripción en inglés.")
    notas.append("Catamarca no tiene título ni descripción pt-BR ni ar: faltan para [estandar].")
    destino = carpeta / NOMBRE
    nombre = carpeta.name
    video = carpeta / f"{nombre}.mp4"
    if not video.is_file():
        otros = [p for p in sorted(carpeta.glob("*.mp4")) if "paquete" not in p.name]
        video = otros[0] if otros else None
        if video is None:
            notas.append("No hay .mp4 en la carpeta: sirve para adoptar, no para subir.")
    mini = carpeta / f"{nombre}.miniatura.jpg"
    if not mini.is_file():
        otras = sorted(carpeta.glob("*miniatura*.jpg")) + sorted(carpeta.glob("*miniatura*.png"))
        mini = otras[0] if otras else None
        if mini is None:
            notas.append("No encontré la miniatura.")
    datos = {
        "video": _rel(video, carpeta) if video else None,
        "title": datos_json["title_es"],
        "description": desc_es,
        "chapters": _capitulos_lista(capitulos_de(desc_es)),
        "tags": [t for t in datos_json.get("tags") or [] if isinstance(t, str)],
        "category": "27",
        "default_language": "es-419",
        "localizations": locs,
        "subtitles": _subtitulos(carpeta, nombre, destino),
        "thumbnail": _rel(mini, carpeta) if mini else None,
        "playlist": None,
        "made_for_kids": False,
        "source": _origen("catamarca", meta, raiz, notas),
    }
    return Conversion("catamarca", meta, destino, _armar(datos), notas)


# --------------------------------------------------------------------------------------------
# 3. upload-metadata.md (tres variantes) y hojas P<n>/metadata.md


def _clasificar(etiqueta: str, idioma_actual: str | None) -> tuple[str | None, str | None]:
    e = etiqueta.lower()
    m = _PARENTESIS.search(etiqueta)
    idioma = _CAMPO_IDIOMA[m.group(1).upper()] if m else idioma_actual
    if "subtitle" in e or "files" in e or "archivos" in e:
        return None, None
    if "descrip" in e:
        return "descripcion", idioma
    if re.search(r"t[ií]tulo|title", e):
        return "titulo", idioma
    if re.search(r"cap[ií]tulos|chapters", e):
        return "capitulos", idioma
    if re.search(r"\btags\b|etiquetas", e):
        return "tags", None
    if re.search(r"miniatura|thumbnail", e):
        return "miniatura", None
    return None, None


_ENCABEZADO = re.compile(r"^(#{2,4})\s+(.*?)\s*$")
_NEGRITA = re.compile(r"^\*\*(?P<etiqueta>[^*]+?)\*\*\s*(?P<resto>.*)$")


def _leer_contenido(lineas: list[str], j: int, campo: str, en_linea: str) -> str:
    en_linea = en_linea.strip()
    if en_linea and not en_linea.startswith(("—", "-", "(")):
        return en_linea.strip("` ")
    n = len(lineas)
    while j < n and not lineas[j].strip():
        j += 1
    if j < n and lineas[j].startswith("```"):
        bloque = []
        j += 1
        while j < n and not lineas[j].startswith("```"):
            bloque.append(lineas[j])
            j += 1
        return "\n".join(bloque).strip("\n")
    if campo in ("titulo", "tags", "miniatura"):
        if j < n and not _ENCABEZADO.match(lineas[j]):
            linea = lineas[j].strip().removeprefix(">").strip()
            if campo == "miniatura":
                m = re.search(r"`([^`]+)`", linea)
                return m.group(1) if m else linea.lstrip("- ").strip()
            return linea.strip("` ")
        return ""
    texto = []
    while j < n:
        linea = lineas[j]
        if _ENCABEZADO.match(linea) or _NEGRITA.match(linea) or linea.strip() == "---":
            break
        texto.append(linea)
        j += 1
    return "\n".join(texto).strip("\n")


def leer_hoja_md(texto: str) -> dict[tuple[str, str | None], str]:
    """Campos de una hoja de metadatos en Markdown: `{(campo, idioma): texto}`."""
    lineas = texto.splitlines()
    campos: dict[tuple[str, str | None], str] = {}
    idioma_actual: str | None = None
    for i, linea in enumerate(lineas):
        m = _ENCABEZADO.match(linea)
        n = _NEGRITA.match(linea)
        if m:
            etiqueta, resto = m.group(2), ""
            if etiqueta.strip().lower() in _SECCION_IDIOMA:
                idioma_actual = _SECCION_IDIOMA[etiqueta.strip().lower()]
                continue
        elif n:
            etiqueta, resto = n.group("etiqueta").rstrip(":"), n.group("resto")
        else:
            continue
        campo, idioma = _clasificar(etiqueta, idioma_actual)
        if campo is None:
            continue
        valor = _leer_contenido(lineas, i + 1, campo, resto)
        if valor:
            campos.setdefault((campo, idioma), valor)
    return campos


_PARTE = re.compile(r"^## (?:Parte (\d+)|P(\d+))\b")


def _partes(texto: str) -> tuple[str, dict[int, str]]:
    """(texto global, {n: texto de la parte})."""
    globales: list[str] = []
    partes: dict[int, list[str]] = {}
    actual: int | None = None
    for linea in texto.splitlines():
        m = _PARTE.match(linea)
        if m:
            actual = int(m.group(1) or m.group(2))
            partes[actual] = []
            continue
        if actual is not None and linea.startswith("## "):
            actual = None
        (partes[actual] if actual is not None else globales).append(linea)
    return "\n".join(globales), {n: "\n".join(t) for n, t in partes.items()}


def _paquete_de_hoja(
    campos: dict[tuple[str, str | None], str],
    globales: dict[tuple[str, str | None], str],
    carpeta_archivos: Path,
    destino: Path,
    raiz_srt: str | None,
    notas: list[str],
) -> dict[str, Any]:
    todos = {**globales, **campos}

    def campo(nombre: str, idioma: str | None) -> str | None:
        return todos.get((nombre, idioma))

    def descripcion(idioma: str) -> str | None:
        d = campo("descripcion", idioma)
        caps = campo("capitulos", idioma)
        if d and caps and not capitulos_de(d):
            return f"{d.rstrip()}\n\n{caps.strip()}"
        return d

    titulo, desc = campo("titulo", "es-419"), descripcion("es-419")
    if not titulo or not desc:
        raise ErrorDeConversion("no encontré título y descripción en español.")
    locs = {}
    for i in TRADUCCIONES:
        t, d = campo("titulo", i), descripcion(i)
        if t and d:
            locs[i] = {"title": t, "description": d}
        elif t or d:
            hay, falta = ("título", "la descripción") if t else ("descripción", "el título")
            notas.append(f"{i}: hay {hay} pero falta {falta}.")
    tags_txt = campo("tags", None)
    if not tags_txt:
        notas.append("No hay etiquetas.")
    mini = None
    nombre_mini = campo("miniatura", None)
    if nombre_mini:
        for candidata in (
            carpeta_archivos / nombre_mini,
            carpeta_archivos / Path(nombre_mini).name,
        ):
            if candidata.is_file():
                mini = candidata
                break
    if mini is None and raiz_srt:
        base = raiz_srt.rsplit("_", 1)[0] if raiz_srt.count("_") else raiz_srt
        for candidata in sorted(carpeta_archivos.glob(f"{raiz_srt}*thumb*.png")) + sorted(
            carpeta_archivos.glob(f"{base}*thumb*.png")
        ):
            if "_EN" not in candidata.name:
                mini = candidata
                break
    if mini is None:
        notas.append("No encontré la miniatura.")
    videos = sorted(carpeta_archivos.glob(f"{raiz_srt or ''}*.mp4"))
    if not videos:
        notas.append("No hay .mp4 (¿archivado?): sirve para adoptar, no para subir.")
    caps = capitulos_de(desc)
    return {
        "video": _rel(videos[0], destino.parent) if videos else None,
        "title": titulo,
        "description": desc,
        "chapters": _capitulos_lista(caps),
        "tags": _tags(tags_txt or ""),
        "category": "27",
        "default_language": "es-419",
        "localizations": locs,
        "subtitles": _subtitulos(carpeta_archivos, raiz_srt, destino),
        "thumbnail": _rel(mini, destino.parent) if mini else None,
        "playlist": None,
        "made_for_kids": False,
    }


def _raiz_de_parte(carpeta: Path, n: int) -> str | None:
    for p in sorted(carpeta.glob("*.srt")):
        par = idioma_de_archivo(p.name)
        if par and re.search(rf"_P{n}$", par[0]):
            return par[0]
    return None


def desde_upload_md(md: Path, raiz: Path) -> list[Conversion]:
    carpeta = md.parent
    texto = md.read_text(encoding="utf-8")
    texto_global, partes = _partes(texto)
    globales = leer_hoja_md(texto_global)
    salida: list[Conversion] = []
    if not partes:
        notas: list[str] = []
        destino = carpeta / NOMBRE
        datos = _paquete_de_hoja(globales, {}, carpeta, destino, None, notas)
        notas.append("La lista de la serie no figura en este formato: completala a mano.")
        datos["source"] = _origen("upload_md", md, raiz, notas)
        return [Conversion("upload_md", md, destino, _armar(datos), notas)]
    for n, texto_parte in sorted(partes.items()):
        notas = []
        subcarpeta = carpeta / f"P{n}"
        hoja = subcarpeta / "metadata.md"
        if hoja.is_file():
            campos = leer_hoja_md(hoja.read_text(encoding="utf-8"))
            archivos, destino, origen = subcarpeta, subcarpeta / NOMBRE, hoja
            raiz_srt = _raiz_de_parte(subcarpeta, n)
        else:
            campos = leer_hoja_md(texto_parte)
            archivos, origen = carpeta, md
            destino = (subcarpeta if subcarpeta.is_dir() else carpeta / f"parte-{n}") / NOMBRE
            raiz_srt = _raiz_de_parte(carpeta, n)
        try:
            datos = _paquete_de_hoja(campos, globales, archivos, destino, raiz_srt, notas)
        except ErrorDeConversion as exc:
            raise ErrorDeConversion(f"{origen} (parte {n}): {exc}") from exc
        notas.append("La lista de la serie no figura en este formato: completala a mano.")
        datos["source"] = _origen("upload_md", origen, raiz, notas)
        salida.append(Conversion("upload_md", origen, destino, _armar(datos), notas))
    return salida


# --------------------------------------------------------------------------------------------
# 4. Shorts: lote1_textos.py


def leer_shorts(py: Path) -> dict[str, Any]:
    """El diccionario SHORTS del archivo, sin ejecutarlo (ast.literal_eval)."""
    arbol = ast.parse(py.read_text(encoding="utf-8"), filename=str(py))
    for nodo in arbol.body:
        if isinstance(nodo, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "SHORTS" for t in nodo.targets
        ):
            valor = nodo.value
            if isinstance(valor, ast.Dict):
                salida = {}
                for k, v in zip(valor.keys, valor.values, strict=True):
                    clave = ast.literal_eval(k) if k is not None else None
                    if isinstance(v, ast.Call) and getattr(v.func, "id", None) == "dict":
                        salida[clave] = {kw.arg: ast.literal_eval(kw.value) for kw in v.keywords}
                    else:
                        salida[clave] = ast.literal_eval(v)
                return salida
    raise ErrorDeConversion(f"{py}: no encontré SHORTS.")


def desde_lote1(py: Path, raiz: Path) -> list[Conversion]:
    salida = []
    carpetas_subs = [raiz / "Shorts" / "subtitulos", py.parent / "subtitulos"]
    for n, s in leer_shorts(py).items():
        notas = [
            "Shorts del lote 1: lote1.py usaba categoría 17 y defaultLanguage «es»; acá va es-419.",
            "Ya están subidos (privados, a mano): usá youtube_adopt_draft con video_id.",
        ]
        vid = s["video"]
        destino = raiz / "Shorts" / "paquetes" / vid / NOMBRE
        subs: dict[str, str] = {}
        for idioma_archivo in ("es", "en-US", "pt-BR", "ar"):
            for c in carpetas_subs:
                p = c / f"{vid}.{idioma_archivo}.srt"
                if p.is_file():
                    subs[IDIOMAS[idioma_archivo]] = _rel(p, destino.parent)
                    break
        if len(subs) < 4:
            notas.append(f"Faltan .srt en Shorts/subtitulos (hay {sorted(subs)}).")
        sale = s.get("sale")
        if sale and datetime.fromisoformat(f"{sale}T16:00:00-03:00") <= datetime.now(UTC):
            notas.append(f"Salía el {sale} (ya pasó): no se pone publish_at.")
            sale = None
        datos = {
            "title": s["tit"]["es"],
            "description": s["desc"]["es"],
            "tags": list(s.get("tags") or []),
            "category": "17",
            "default_language": "es-419",
            "localizations": {
                i: {"title": s["tit"][i], "description": s["desc"][i]}
                for i in TRADUCCIONES
                if i in s.get("tit", {}) and i in s.get("desc", {})
            },
            "subtitles": subs,
            "publish_at": f"{sale}T16:00:00-03:00" if sale else None,
            "made_for_kids": False,
            "source": _origen("lote1", py, raiz, [*notas, f"Short {n} (orden {s.get('orden')})."]),
        }
        salida.append(Conversion("lote1", py, destino, _armar(datos), notas))
    return salida


# --------------------------------------------------------------------------------------------
# Descubrimiento, vista previa y escritura


def descubrir(raiz: Path, formatos: tuple[str, ...] = FORMATOS) -> list[tuple[str, Path]]:
    fuentes: list[tuple[str, Path]] = []
    if "metadata_md" in formatos:
        for p in sorted(raiz.rglob("metadata.md")):
            if _ignorado(p, raiz):
                continue
            try:
                if re.search(r"^\| es-419 \| ", p.read_text(encoding="utf-8"), re.M):
                    fuentes.append(("metadata_md", p))
            except (OSError, UnicodeDecodeError):
                continue
    if "catamarca" in formatos:
        for p in sorted(raiz.rglob("metadata.json")):
            if not _ignorado(p, raiz) and p.parent.name.startswith("EP-"):
                fuentes.append(("catamarca", p))
    if "upload_md" in formatos:
        fuentes += [
            ("upload_md", p)
            for p in sorted(raiz.rglob("upload-metadata.md"))
            if not _ignorado(p, raiz)
        ]
    if "lote1" in formatos:
        fuentes += [
            ("lote1", p) for p in sorted(raiz.rglob("lote1_textos.py")) if not _ignorado(p, raiz)
        ]
    return fuentes


def convertir(formato: str, ruta: Path, raiz: Path) -> list[Conversion]:
    if formato == "metadata_md":
        return [desde_metadata_md(ruta, raiz)]
    if formato == "catamarca":
        return [desde_catamarca(ruta, raiz)]
    if formato == "upload_md":
        return desde_upload_md(ruta, raiz)
    if formato == "lote1":
        return desde_lote1(ruta, raiz)
    raise ErrorDeConversion(f"formato desconocido: {formato}")


def formato_de(ruta: Path) -> str:
    if ruta.name == "metadata.json":
        return "catamarca"
    if ruta.name == "upload-metadata.md":
        return "upload_md"
    if ruta.name.endswith(".py"):
        return "lote1"
    return "metadata_md"


def texto_json(paquete: dict[str, Any]) -> str:
    return json.dumps(paquete, ensure_ascii=False, indent=2) + "\n"


def diff(conv: Conversion) -> str | None:
    """Diff contra el paquete.json que ya existe (sin `source.convertido`, que cambia siempre)."""
    if not conv.destino.is_file():
        return None
    try:
        actual = json.loads(conv.destino.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        actual = {}

    def sin_fecha(d: dict[str, Any]) -> dict[str, Any]:
        d = json.loads(json.dumps(d))
        (d.get("source") or {}).pop("convertido", None)
        return d

    a, b = texto_json(sin_fecha(actual)), texto_json(sin_fecha(conv.paquete))
    if a == b:
        return ""
    return "".join(
        difflib.unified_diff(
            a.splitlines(True), b.splitlines(True), "paquete.json (actual)", "paquete.json (nuevo)"
        )
    )


def escribir(conv: Conversion, pisar: bool) -> str:
    if conv.destino.exists() and not pisar:
        return "ya existe: no lo piso (usá --pisar)"
    conv.destino.parent.mkdir(parents=True, exist_ok=True)
    fd, temporal = tempfile.mkstemp(prefix=".paquete-", suffix=".tmp", dir=conv.destino.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(texto_json(conv.paquete))
        os.chmod(temporal, 0o644)
        os.replace(temporal, conv.destino)
    except BaseException:
        Path(temporal).unlink(missing_ok=True)
        raise
    return "escrito"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("rutas", nargs="*", type=Path, help="archivos de origen (por defecto, todos)")
    ap.add_argument("--raiz", type=Path, default=Path("~/Documents/Horacio").expanduser())
    ap.add_argument("--formato", choices=FORMATOS, action="append")
    ap.add_argument("--resumen", action="store_true", help="solo conteos y faltantes")
    ap.add_argument("--escribir", action="store_true", help="escribe los paquete.json")
    ap.add_argument("--pisar", action="store_true", help="con --escribir, pisa los existentes")
    args = ap.parse_args(argv)
    raiz = args.raiz.expanduser().resolve()
    formatos = tuple(args.formato or FORMATOS)
    if args.rutas:
        fuentes = [(formato_de(p), p.expanduser().resolve()) for p in args.rutas]
    else:
        fuentes = descubrir(raiz, formatos)
    config = Config(miniaturas=Miniaturas(carpeta_permitida=str(raiz)))
    total = validos = completos = 0
    fallidas: list[str] = []
    faltantes: Counter[str] = Counter()
    errores: Counter[str] = Counter()
    por_formato: Counter[str] = Counter()
    for formato, ruta in fuentes:
        try:
            conversiones = convertir(formato, ruta, raiz)
        except (ErrorDeConversion, OSError, ValueError, KeyError, SyntaxError) as exc:
            fallidas.append(f"{ruta}: {exc.__class__.__name__}: {exc}")
            continue
        for conv in conversiones:
            total += 1
            por_formato[conv.formato] += 1
            rev = revisar_paquete(Paquete.model_validate(conv.paquete), conv.destino.parent, config)
            validos += rev.valido
            completos += rev.completo
            faltantes.update(rev.faltantes)
            errores.update(re.sub(r"\d+", "N", e.split(":")[0]) for e in rev.errores)
            rel = (
                conv.destino.relative_to(raiz)
                if conv.destino.is_relative_to(raiz)
                else conv.destino
            )
            estado = "completo" if rev.completo else "válido" if rev.valido else "con errores"
            print(f"== [{conv.formato}] {rel}  ({estado})")
            if not args.resumen:
                print(texto_json(conv.paquete))
                for e in rev.errores:
                    print(f"   ERROR: {e}")
                for f in rev.faltantes:
                    print(f"   falta: {f}")
                for n in conv.notas:
                    print(f"   nota: {n}")
                d = diff(conv)
                if d is None:
                    print("   (no hay paquete.json todavía)")
                elif d == "":
                    print("   (igual al paquete.json existente)")
                else:
                    print(d)
            if args.escribir:
                print(f"   → {escribir(conv, args.pisar)}")
    print()
    print(
        f"Fuentes: {len(fuentes)}; paquetes: {total} ({dict(por_formato)}); "
        f"válidos: {validos}; completos contra [estandar]: {completos}; "
        f"fuentes que no se pudieron convertir: {len(fallidas)}"
    )
    if faltantes:
        print("Lo que más falta:")
        for texto, n in faltantes.most_common():
            print(f"  {n:3d}  {texto}")
    if errores:
        print("Errores más comunes:")
        for texto, n in errores.most_common(10):
            print(f"  {n:3d}  {texto}")
    for f in fallidas:
        print(f"  NO SE PUDO: {f}")
    if not args.escribir:
        print(
            "\nVista previa: no se escribió nada. Para escribir, --escribir (y --pisar para pisar)."
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
