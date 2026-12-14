"""Adaptador del repo de Horacio (`~/Documents/Horacio`, plan §5). Solo lectura.

El repo cambia seguido: el propietario reorganiza carpetas y archiva en Google Drive los videos
terminados (y los borra del disco). Por eso:

- Todas las rutas salen de `[fuente_local]` en config.toml (con valores por defecto que siguen
  la estructura del 2026-12-14); acá no hay rutas fijas.
- Nada se lee al crear el adaptador; cada `videos()` vuelve a mirar el disco. Lo que falta se
  saltea y queda anotado en `diagnostico()`, nunca rompe.
- Lo único que se escribe en el repo es `subida.json` (línea E, `record_upload`), con vista
  previa, token de confirmación, respaldo del anterior y escritura atómica. Las coincidencias
  de Catamarca confirmadas a mano se guardan en la base SQLite de la caché
  (`CoincidenciasCatamarca`).

De dónde sale cada cosa (en orden de prioridad para el título):
1. `indices_youtube` (lista `{id, titulo, estado, fecha, duracion}` leída de YouTube).
2. `indice_finalizados` (`01_finalizados/INDICE.tsv`): tipo, estado, `id_origen` de los Shorts
   recortados de terceros y `ruta_local`.
3. `mapa_shorts` y los `.srt` de `subtitulos_shorts` (`<id>.<idioma>.srt`). **Ojo:** el `[ID]`
   de las carpetas de Shorts y muchos nombres de `.srt` son del video ORIGINAL de un tercero;
   el ID propio sale de `id_origen` en INDICE.tsv. Un ID que no se puede atar queda sin
   `youtube_id` (clave `short:<ID>`).
4. `subidas` (`subida.json` de los episodios de series: campo `video`).
5. `indice_fuentes` (`indice/fuentes.tsv`: `youtube_id` y la transcripción en español).
6. Carpetas de Catamarca (`EP-xx-yy_*`) con su `metadata.json`, y el ID de `cola_catamarca`.
7. `carpetas_video` (`Video*`, `Simetria`): transcripciones `<Slug>_v<n>.{srt,tsv,txt}`. Una
   carpeta con la misma transcripción (mismo contenido) que otra entrada se une a esa.
"""

from __future__ import annotations

import csv
import fnmatch
import hashlib
import json
import os
import re
import sqlite3
import tempfile
import threading
import unicodedata
from dataclasses import dataclass, field
from datetime import UTC, datetime
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

from ..config import Config, FuenteLocal
from ..errores import ErrorYouTubeStudio
from ..paquete import cargar_paquete
from ..safety import ConfirmacionInvalida, Seguridad
from ..tools.write import guardar_respaldo
from .base import LocalVideo, Paquete, Segmento, Transcript, VistaPreviaLocal

# Sufijo de idioma en los nombres de subtítulos → código de YouTube.
IDIOMAS = {
    "ES": "es-419",
    "es": "es-419",
    "es-419": "es-419",
    "EN": "en-US",
    "en": "en-US",
    "en-US": "en-US",
    "PT-BR": "pt-BR",
    "pt-BR": "pt-BR",
    "AR": "ar",
    "ar": "ar",
}
IDIOMA_TRANSCRIPCION = "es-419"  # el idioma de las transcripciones de origen (siempre español)
_SUFIJO_IDIOMA = re.compile(
    r"^(?P<raiz>.+?)[._](?P<idioma>"
    + "|".join(sorted(map(re.escape, IDIOMAS), key=len)[::-1])
    + r")\.srt$"
)
_TRANSCRIPCION_LOCAL = re.compile(r"^(?P<raiz>.+_v\d+)\.(?P<ext>srt|tsv|txt)$")
_ID_YOUTUBE = re.compile(r"^[A-Za-z0-9_-]{11}$")
_ID_EN_CORCHETES = re.compile(r"\[([A-Za-z0-9_-]{11})\]\s*$")
_EP = re.compile(r"^(EP-[A-Z]\d+-\d+)")
_TIEMPO_SRT = re.compile(
    r"(\d{1,2}):(\d{2}):(\d{2})[,.](\d{1,3})\s*-->\s*(\d{1,2}):(\d{2}):(\d{2})[,.](\d{1,3})"
)
_ETIQUETAS = re.compile(r"<[^>]+>|\{\\[^}]*\}")
_ORDEN_EXT = {".srt": 0, ".tsv": 1, ".txt": 2}
_IMAGENES = {".jpg", ".jpeg", ".png"}
_PALABRAS_DEL_CANAL = {"horacio", "anselmi", "prof", "profe"}
_VACIAS = {
    "a", "al", "con", "de", "del", "el", "en", "es", "la", "las", "lo", "los", "o", "para",
    "por", "que", "se", "su", "un", "una", "y",
}  # fmt: skip


class SinImplementar(ErrorYouTubeStudio):
    pass


class ErrorDeSubida(ErrorYouTubeStudio):
    pass


NOMBRE_SUBIDA = "subida.json"
# Campos de subida.json: los que ya escriben los subir*.py de las series, más `publish_at` y
# `estado` (línea E).
CAMPOS_SUBIDA = frozenset(
    {
        "video", "privacidad", "subido", "miniatura", "lista", "subtitulos", "verificado",
        "metadatos", "sale", "nota", "publish_at", "estado",
    }
)  # fmt: skip


# --------------------------------------------------------------------------------------------
# Funciones puras


def idioma_de_archivo(nombre: str) -> tuple[str, str] | None:
    """`Demo_P1_ES.srt` → (`Demo_P1`, `es-419`). `None` si el nombre no tiene idioma."""
    m = _SUFIJO_IDIOMA.match(nombre)
    if not m:
        return None
    return m.group("raiz"), IDIOMAS[m.group("idioma")]


def _segundos(h: str, m: str, s: str, ms: str) -> float:
    return int(h) * 3600 + int(m) * 60 + int(s) + int(ms.ljust(3, "0")[:3]) / 1000


def leer_srt(ruta: Path) -> list[Segmento]:
    return parsear_srt(ruta.read_text(encoding="utf-8-sig", errors="replace"))


def parsear_srt(texto: str) -> list[Segmento]:
    texto = texto.lstrip("﻿").replace("\r\n", "\n")
    segmentos = []
    for bloque in re.split(r"\n\s*\n", texto):
        lineas = [ln.strip() for ln in bloque.strip().split("\n")]
        for i, linea in enumerate(lineas):
            m = _TIEMPO_SRT.search(linea)
            if m:
                cuerpo = " ".join(ln for ln in lineas[i + 1 :] if ln)
                cuerpo = re.sub(r"\s+", " ", _ETIQUETAS.sub("", cuerpo)).strip()
                if cuerpo:
                    g = m.groups()
                    segmentos.append(Segmento(_segundos(*g[:4]), _segundos(*g[4:]), cuerpo))
                break
    return segmentos


def leer_tsv(ruta: Path) -> list[Segmento]:
    """TSV del pipeline: `start  end  text` en milisegundos (con o sin encabezado)."""
    segmentos = []
    with ruta.open(encoding="utf-8-sig", errors="replace", newline="") as fh:
        for fila in csv.reader(fh, delimiter="\t"):
            if len(fila) < 3:
                continue
            try:
                inicio, fin = int(float(fila[0])), int(float(fila[1]))
            except ValueError:
                continue  # encabezado
            texto = fila[2].strip()
            if texto:
                segmentos.append(Segmento(inicio / 1000, fin / 1000, texto))
    return segmentos


def normalizar_titulo(titulo: str) -> str:
    t = unicodedata.normalize("NFKD", titulo or "")
    t = "".join(c for c in t if not unicodedata.combining(c)).lower()
    t = re.sub(r"[^a-z0-9ñ]+", " ", t)
    return " ".join(p for p in t.split() if p not in _PALABRAS_DEL_CANAL)


def similitud(a: str, b: str) -> float:
    """0 a 1. Mitad parecido de texto, mitad cuántas palabras con peso comparten."""
    na, nb = normalizar_titulo(a), normalizar_titulo(b)
    if not na or not nb:
        return 0.0
    texto = SequenceMatcher(None, na, nb).ratio()
    ta = {p for p in na.split() if p not in _VACIAS}
    tb = {p for p in nb.split() if p not in _VACIAS}
    palabras = len(ta & tb) / min(len(ta), len(tb)) if ta and tb else 0.0
    return round(0.5 * texto + 0.5 * palabras, 3)


def confianza(puntaje: float) -> str:
    return "alta" if puntaje >= 0.8 else "media" if puntaje >= 0.6 else "baja"


def _huella(ruta: Path) -> str | None:
    try:
        return hashlib.sha256(ruta.read_bytes()).hexdigest()
    except OSError:
        return None


# --------------------------------------------------------------------------------------------
# Coincidencias de Catamarca (en la base de la caché, nunca en el repo)


class CoincidenciasCatamarca:
    def __init__(self, ruta: Path):
        self.ruta = ruta
        self._lock = threading.Lock()
        self._lista = False

    def _conectar(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.ruta, timeout=10)
        if not self._lista:
            db.execute(
                "CREATE TABLE IF NOT EXISTS catamarca_confirmadas ("
                " ep TEXT PRIMARY KEY, video_id TEXT NOT NULL, titulo TEXT, confirmado TEXT)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS catamarca_propuestas ("
                " ep TEXT NOT NULL, video_id TEXT NOT NULL, titulo TEXT, puntaje REAL,"
                " confianza TEXT, propuesto TEXT, PRIMARY KEY (ep, video_id))"
            )
            self._lista = True
        return db

    @staticmethod
    def _ahora() -> str:
        return datetime.now(UTC).isoformat(timespec="seconds")

    def confirmar(self, ep: str, video_id: str, titulo: str | None) -> None:
        with self._lock, self._conectar() as db:
            db.execute(
                "INSERT OR REPLACE INTO catamarca_confirmadas VALUES (?, ?, ?, ?)",
                (ep, video_id, titulo, self._ahora()),
            )

    def borrar(self, ep: str) -> bool:
        with self._lock, self._conectar() as db:
            return db.execute("DELETE FROM catamarca_confirmadas WHERE ep = ?", (ep,)).rowcount > 0

    def confirmadas(self) -> dict[str, dict[str, Any]]:
        if not self.ruta.parent.exists():
            return {}
        with self._conectar() as db:
            filas = db.execute(
                "SELECT ep, video_id, titulo, confirmado FROM catamarca_confirmadas ORDER BY ep"
            ).fetchall()
        return {f[0]: {"video_id": f[1], "titulo": f[2], "confirmado": f[3]} for f in filas}

    def guardar_propuestas(self, ep: str, propuestas: list[dict[str, Any]]) -> None:
        ahora = self._ahora()
        with self._lock, self._conectar() as db:
            db.execute("DELETE FROM catamarca_propuestas WHERE ep = ?", (ep,))
            db.executemany(
                "INSERT INTO catamarca_propuestas VALUES (?, ?, ?, ?, ?, ?)",
                [
                    (ep, p["video_id"], p["titulo"], p["puntaje"], p["confianza"], ahora)
                    for p in propuestas
                ],
            )

    def propuestas(self) -> dict[str, list[dict[str, Any]]]:
        with self._conectar() as db:
            filas = db.execute(
                "SELECT ep, video_id, titulo, puntaje, confianza, propuesto"
                " FROM catamarca_propuestas ORDER BY ep, puntaje DESC"
            ).fetchall()
        salida: dict[str, list[dict[str, Any]]] = {}
        for ep, vid, titulo, puntaje, conf, cuando in filas:
            salida.setdefault(ep, []).append(
                {
                    "video_id": vid,
                    "titulo": titulo,
                    "puntaje": puntaje,
                    "confianza": conf,
                    "propuesto": cuando,
                }
            )
        return salida


# --------------------------------------------------------------------------------------------
# Acumulador de lo que se encuentra en disco


@dataclass(eq=False)
class _Registro:
    clave: str
    youtube_id: str | None = None
    tipo: str | None = None
    serie: str | None = None
    ep: str | None = None
    id_origen: str | None = None
    carpetas: list[Path] = field(default_factory=list)
    titulos: list[tuple[float, str]] = field(default_factory=list)
    ancla: Path | None = None  # transcripción en español indicada por un índice o carpeta
    subtitulos: dict[str, Path] = field(default_factory=dict)
    fuentes: set[str] = field(default_factory=set)
    datos: dict[str, Any] = field(default_factory=dict)  # estado, fecha, duracion
    conflictos: list[str] = field(default_factory=list)
    confirmada: bool = False

    def titulo(self, prioridad: float, valor: Any) -> None:
        if isinstance(valor, str) and valor.strip():
            self.titulos.append((prioridad, valor.strip()))

    def dato(self, clave: str, valor: Any) -> None:
        if valor not in (None, "") and clave not in self.datos:
            self.datos[clave] = valor

    def carpeta(self, ruta: Path, primero: bool = False) -> None:
        if ruta not in self.carpetas:
            if primero:
                self.carpetas.insert(0, ruta)
            else:
                self.carpetas.append(ruta)


class _Acumulador:
    def __init__(self) -> None:
        self.registros: list[_Registro] = []
        self.por_id: dict[str, _Registro] = {}
        self.por_clave: dict[str, _Registro] = {}

    def nuevo(self, clave: str) -> _Registro:
        if clave in self.por_clave:
            return self.por_clave[clave]
        r = _Registro(clave=clave)
        self.registros.append(r)
        self.por_clave[clave] = r
        return r

    def de_id(self, yid: str) -> _Registro:
        if yid in self.por_id:
            return self.por_id[yid]
        r = self.nuevo(yid)
        r.youtube_id = yid
        self.por_id[yid] = r
        return r

    def asignar_id(self, r: _Registro, yid: str, fuente: str) -> _Registro:
        if r.youtube_id == yid:
            return r
        if r.youtube_id:
            r.conflictos.append(f"{fuente} dice {yid}, pero ya tenía {r.youtube_id}")
            return r
        otro = self.por_id.get(yid)
        r.youtube_id = yid
        self.por_id[yid] = r
        if otro is not None and otro is not r:
            self._unir(r, otro)
        return r

    def _unir(self, r: _Registro, otro: _Registro) -> None:
        for c in otro.carpetas:
            r.carpeta(c)
        r.titulos += otro.titulos
        r.ancla = r.ancla or otro.ancla
        for k, v in otro.subtitulos.items():
            r.subtitulos.setdefault(k, v)
        r.fuentes |= otro.fuentes
        for k, v in otro.datos.items():
            r.dato(k, v)
        r.conflictos += otro.conflictos
        r.tipo = r.tipo or otro.tipo
        r.serie = r.serie or otro.serie
        r.id_origen = r.id_origen or otro.id_origen
        r.ep = r.ep or otro.ep
        self.registros.remove(otro)
        for clave, valor in list(self.por_clave.items()):
            if valor is otro:
                self.por_clave[clave] = r


# --------------------------------------------------------------------------------------------
# Adaptador


class FuenteHoracio:
    """`ContentSource` del repo de Horacio. Ver el docstring del módulo."""

    def __init__(
        self,
        raiz: Path,
        ajustes: FuenteLocal,
        ruta_cache: Path,
        seguridad: Seguridad | None = None,
    ):
        self.raiz = raiz
        self.ajustes = ajustes
        self.coincidencias = CoincidenciasCatamarca(ruta_cache)
        self.seguridad = seguridad
        self._tokens_usados: set[str] = set()
        self._diagnostico: dict[str, Any] = {}

    # --- utilidades de rutas

    def _ignorado(self, ruta: Path) -> bool:
        try:
            partes = ruta.relative_to(self.raiz).parts
        except ValueError:
            return True
        return any(fnmatch.fnmatch(p, patron) for p in partes for patron in self.ajustes.ignorar)

    def _glob(self, patron: str) -> list[Path]:
        try:
            return sorted(p for p in self.raiz.glob(patron) if not self._ignorado(p))
        except (OSError, ValueError):
            return []

    def relativa(self, ruta: Path | None) -> str | None:
        if ruta is None:
            return None
        try:
            return ruta.relative_to(self.raiz).as_posix()
        except ValueError:
            return str(ruta)

    def _dentro(self, valor: str) -> Path | None:
        """Ruta de un índice → absoluta dentro de la raíz, o `None` si queda afuera."""
        p = Path(valor).expanduser()
        if not p.is_absolute():
            p = self.raiz / p
        try:
            p.resolve().relative_to(self.raiz.resolve())
        except ValueError:
            return None
        return p

    def _aviso(self, texto: str) -> None:
        self._diagnostico["avisos"].append(texto)

    def _leer_json(self, rel: str) -> Any:
        ruta = self.raiz / rel
        if not ruta.is_file():
            self._aviso(f"{rel} no existe; lo salteo.")
            return None
        try:
            return json.loads(ruta.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            self._aviso(f"{rel}: no se pudo leer ({exc.__class__.__name__}); lo salteo.")
            return None

    def _leer_tsv(self, rel: str) -> list[dict[str, str]]:
        ruta = self.raiz / rel
        if not ruta.is_file():
            self._aviso(f"{rel} no existe; lo salteo.")
            return []
        try:
            with ruta.open(encoding="utf-8-sig", newline="") as fh:
                return [
                    {k: (v or "").strip() for k, v in fila.items() if k}
                    for fila in csv.DictReader(fh, delimiter="\t")
                ]
        except (OSError, csv.Error, UnicodeDecodeError) as exc:
            self._aviso(f"{rel}: no se pudo leer ({exc.__class__.__name__}); lo salteo.")
            return []

    @staticmethod
    def _metadata(carpeta: Path) -> dict[str, Any]:
        try:
            datos = json.loads((carpeta / "metadata.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return datos if isinstance(datos, dict) else {}

    def _serie(self, carpeta: Path) -> str | None:
        partes = list(Path(self.relativa(carpeta) or "").parts)
        if partes and partes[0] == "01_finalizados":
            partes = partes[1:]
        if len(partes) < 2 or partes[0] in ("indice", "02_herramientas", "03_trabajo"):
            return None
        return partes[0]

    # --- escaneo

    def diagnostico(self) -> dict[str, Any]:
        """Lo que se salteó en el último `videos()` (lo corre si todavía no se corrió)."""
        if not self._diagnostico:
            self.videos()
        return self._diagnostico

    def videos(self) -> list[LocalVideo]:
        self._diagnostico = {
            "raiz": str(self.raiz),
            "avisos": [],
            "fuera_de_la_raiz": 0,
            "sin_archivos_locales": 0,
            "conflictos": 0,
        }
        if not self.raiz.is_dir():
            self._aviso(f"La raíz {self.raiz} no existe: no hay videos locales.")
            return []
        acc = _Acumulador()
        self._fuentes_tsv(acc)
        self._carpetas_video(acc)
        self._catamarca(acc)
        self._subidas(acc)
        origen_a_propio = self._finalizados(acc)
        self._shorts(acc, origen_a_propio)
        self._indices_youtube(acc)
        self._confirmadas(acc)
        salida = [v for r in acc.registros if (v := self._cerrar(r)) is not None]
        salida.sort(key=lambda v: (v.serie or "", v.clave))
        self._diagnostico["videos"] = len(salida)
        return salida

    def _fuentes_tsv(self, acc: _Acumulador) -> None:
        for fila in self._leer_tsv(self.ajustes.indice_fuentes):
            yid, clave = fila.get("youtube_id", ""), fila.get("id", "")
            if yid and _ID_YOUTUBE.match(yid):
                r = acc.de_id(yid)
            elif clave:
                r = acc.nuevo(clave)
            else:
                continue
            r.fuentes.add("fuentes.tsv")
            r.titulo(4, fila.get("titulo"))
            r.dato("estado", fila.get("estado"))
            trans = fila.get("transcripcion", "")
            if trans:
                ruta = self._dentro(trans)
                if ruta is None:
                    self._diagnostico["fuera_de_la_raiz"] += 1
                elif ruta.is_file() and not self._ignorado(ruta):
                    r.ancla = ruta
                    r.carpeta(ruta.parent)

    def _carpetas_video(self, acc: _Acumulador) -> None:
        por_ruta = {r.ancla.resolve(): r for r in acc.registros if r.ancla}
        por_huella = {h: r for r in acc.registros if r.ancla and (h := _huella(r.ancla))}
        for patron in self.ajustes.carpetas_video:
            for carpeta in self._glob(patron):
                if not carpeta.is_dir():
                    continue
                candidatas = sorted(
                    (p for p in carpeta.iterdir() if _TRANSCRIPCION_LOCAL.match(p.name)),
                    key=lambda p: (_ORDEN_EXT[p.suffix], p.name),
                )
                if not candidatas:
                    continue
                ancla = candidatas[0]
                r = por_ruta.get(ancla.resolve()) or por_huella.get(_huella(ancla) or "")
                if r is None:
                    r = acc.nuevo(self.relativa(carpeta) or carpeta.name)
                    r.ancla = ancla
                    por_huella[_huella(ancla) or ""] = r
                tiene_meta = (carpeta / "metadata.json").exists()
                r.carpeta(carpeta, primero=tiene_meta)
                r.fuentes.add("carpeta de video")
                meta = self._metadata(carpeta)
                partes = meta.get("parts") if isinstance(meta.get("parts"), dict) else {}
                if partes:
                    primera = next(iter(partes.values()))
                    if isinstance(primera, dict):
                        r.titulo(5, primera.get("title_es"))
                try:
                    video = json.loads((carpeta / "video.json").read_text(encoding="utf-8"))
                    r.titulo(6, video.get("slug"))
                except (OSError, ValueError, AttributeError):
                    pass
                r.titulo(9, carpeta.name)

    def _catamarca(self, acc: _Acumulador) -> None:
        for patron in self.ajustes.carpetas_catamarca:
            for carpeta in self._glob(patron):
                m = _EP.match(carpeta.name)
                if not (m and carpeta.is_dir()):
                    continue
                r = acc.nuevo(m.group(1))
                r.ep, r.serie, r.tipo = m.group(1), "Catamarca", "largo"
                meta = self._metadata(carpeta)
                r.carpeta(carpeta, primero=bool(meta))
                r.fuentes.add("carpeta de Catamarca")
                r.titulo(5, meta.get("title_es"))
                r.titulo(9, carpeta.name)
        cola = self._leer_json(self.ajustes.cola_catamarca)
        episodios = cola.get("episodios") if isinstance(cola, dict) else None
        if not isinstance(episodios, dict):
            return
        for ep, datos in episodios.items():
            if ep not in acc.por_clave or not isinstance(datos, dict):
                continue
            r = acc.por_clave[ep]
            r.dato("estado", datos.get("estado"))
            r.dato("fecha", datos.get("fecha"))
            yid = datos.get("id_youtube") or datos.get("youtube_id")
            if isinstance(yid, str) and _ID_YOUTUBE.match(yid):
                acc.asignar_id(r, yid, "cola.json")
                r.fuentes.add("cola.json")

    def _subidas(self, acc: _Acumulador) -> None:
        for patron in self.ajustes.subidas:
            for ruta in self._glob(patron):
                try:
                    datos = json.loads(ruta.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    self._aviso(f"{self.relativa(ruta)}: no se pudo leer; lo salteo.")
                    continue
                yid = datos.get("video") if isinstance(datos, dict) else None
                if not (isinstance(yid, str) and _ID_YOUTUBE.match(yid)):
                    continue
                r = acc.de_id(yid)
                r.carpeta(ruta.parent, primero=True)
                r.fuentes.add("subida.json")
                verificado = datos.get("verificado")
                if isinstance(verificado, dict):
                    r.titulo(3, verificado.get("titulo"))
                r.titulo(9, ruta.parent.name)

    def _finalizados(self, acc: _Acumulador) -> dict[str, str]:
        por_carpeta = {c.resolve(): r for r in acc.registros for c in r.carpetas}
        origen_a_propio: dict[str, str] = {}
        for fila in self._leer_tsv(self.ajustes.indice_finalizados):
            yid = fila.get("youtube_id", "")
            if not _ID_YOUTUBE.match(yid):
                continue
            ruta_local = self._dentro(fila["ruta_local"]) if fila.get("ruta_local") else None
            propietario = por_carpeta.get(ruta_local.parent.resolve()) if ruta_local else None
            r = acc.asignar_id(propietario, yid, "INDICE.tsv") if propietario else acc.de_id(yid)
            r.fuentes.add("INDICE.tsv")
            r.titulo(1, fila.get("titulo"))
            tipo = fila.get("tipo", "")
            r.tipo = r.tipo or ("short" if tipo.startswith("short") else "largo" if tipo else None)
            r.dato("estado", fila.get("estado"))
            r.dato("fecha", fila.get("fecha"))
            origen = fila.get("id_origen", "")
            if _ID_YOUTUBE.match(origen):
                r.id_origen = origen
                origen_a_propio[origen] = yid
            if ruta_local and ruta_local.parent.is_dir() and not self._ignorado(ruta_local):
                r.carpeta(ruta_local.parent)
        return origen_a_propio

    def _shorts(self, acc: _Acumulador, origen_a_propio: dict[str, str]) -> None:
        mapa = self._leer_json(self.ajustes.mapa_shorts)
        for item in mapa if isinstance(mapa, list) else []:
            yid = item.get("video_id") if isinstance(item, dict) else None
            if isinstance(yid, str) and _ID_YOUTUBE.match(yid):
                r = acc.de_id(yid)
                r.tipo = "short"
                r.fuentes.add("mapa.json")
                r.titulo(2, item.get("titulo"))
                r.dato("confianza_mapa", item.get("confianza"))

        def registro_de(nombre: str) -> _Registro:
            if nombre in origen_a_propio:
                r = acc.de_id(origen_a_propio[nombre])
                r.id_origen = nombre
            elif nombre in acc.por_id:
                r = acc.por_id[nombre]
            else:
                r = acc.nuevo(f"short:{nombre}")
                r.id_origen = nombre
                r.titulo(9, nombre)
            r.tipo = r.tipo or "short"
            return r

        carpeta_subs = self.raiz / self.ajustes.subtitulos_shorts
        if carpeta_subs.is_dir() and not self._ignorado(carpeta_subs):
            grupos: dict[str, dict[str, Path]] = {}
            for p in sorted(carpeta_subs.glob("*.srt")):
                nombre, _, resto = p.name.partition(".")
                idioma = IDIOMAS.get(resto.removesuffix(".srt"))
                if idioma and _ID_YOUTUBE.match(nombre):
                    grupos.setdefault(nombre, {})[idioma] = p
            for nombre, subs in grupos.items():
                r = registro_de(nombre)
                r.fuentes.add("subtítulos de Shorts")
                for idioma, p in subs.items():
                    r.subtitulos.setdefault(idioma, p)
                if "es-419" in subs and r.ancla is None:
                    r.ancla = subs["es-419"]
                r.carpeta(carpeta_subs)
        elif self.ajustes.subtitulos_shorts:
            self._aviso(f"{self.ajustes.subtitulos_shorts} no existe; lo salteo.")

        for patron in self.ajustes.carpetas_shorts:
            for carpeta in self._glob(patron):
                m = _ID_EN_CORCHETES.search(carpeta.name)
                if not (m and carpeta.is_dir()):
                    continue
                r = registro_de(m.group(1))
                r.carpeta(carpeta, primero=True)
                r.serie = r.serie or carpeta.parent.name
                r.fuentes.add("carpeta de Shorts")
                r.titulo(8, _ID_EN_CORCHETES.sub("", carpeta.name).replace("_", " "))

    def _indices_youtube(self, acc: _Acumulador) -> None:
        orden = 0
        for patron in self.ajustes.indices_youtube:
            rutas = self._glob(patron)
            if not rutas and not any(c in patron for c in "*?["):
                self._aviso(f"{patron} no existe; lo salteo.")
            for ruta in sorted(rutas, reverse=True):  # estado-youtube-<fecha>: el más nuevo antes
                try:
                    datos = json.loads(ruta.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    self._aviso(f"{self.relativa(ruta)}: no se pudo leer; lo salteo.")
                    continue
                for item in datos if isinstance(datos, list) else []:
                    yid = item.get("id") if isinstance(item, dict) else None
                    if yid not in acc.por_id:
                        continue  # sin nada local no es un video local
                    r = acc.por_id[yid]
                    r.titulo(orden / 100, item.get("titulo"))
                    r.dato("estado_youtube", item.get("estado"))
                    r.dato("fecha", item.get("fecha") or item.get("publish_at"))
                    r.dato("duracion", item.get("duracion"))
                    r.fuentes.add(self.relativa(ruta) or ruta.name)
                orden += 1

    def _confirmadas(self, acc: _Acumulador) -> None:
        try:
            confirmadas = self.coincidencias.confirmadas()
        except sqlite3.Error as exc:
            self._aviso(f"No pude leer las coincidencias confirmadas: {exc}")
            return
        for ep, datos in confirmadas.items():
            r = acc.por_clave.get(ep)
            if r is None:
                continue
            if r.youtube_id is None:
                acc.asignar_id(r, datos["video_id"], "coincidencia confirmada")
                r.confirmada = True
                r.fuentes.add("coincidencia confirmada")
            elif r.youtube_id != datos["video_id"]:
                r.conflictos.append(
                    f"la coincidencia confirmada dice {datos['video_id']}, pero los archivos "
                    f"dicen {r.youtube_id} (gana el de los archivos)"
                )

    # --- armado final

    def _grupo_de_subtitulos(self, carpetas: list[Path]) -> dict[str, Path]:
        grupos: dict[str, dict[str, Path]] = {}
        nombres = {c.name for c in carpetas}
        for c in carpetas:
            if not c.is_dir():
                continue
            for p in sorted(c.glob("*.srt")):
                par = idioma_de_archivo(p.name)
                if par:
                    grupos.setdefault(par[0], {}).setdefault(par[1], p)
        if not grupos:
            return {}
        mejor = max(grupos, key=lambda s: (s in nombres, len(grupos[s]), -len(s)))
        return grupos[mejor]

    @staticmethod
    def _hermanos(ancla: Path) -> dict[str, Path]:
        """Subtítulos con la misma raíz que la transcripción (`Demo_P1_ES.srt` → `Demo_P1_*`)."""
        par = idioma_de_archivo(ancla.name)
        raiz = par[0] if par else ancla.stem
        salida: dict[str, Path] = {}
        if not ancla.parent.is_dir():
            return salida
        for p in sorted(ancla.parent.glob("*.srt")):
            otro = idioma_de_archivo(p.name)
            if otro and otro[0] == raiz:
                salida.setdefault(otro[1], p)
        return salida

    def _candidatas(self, ancla: Path | None, subs: dict[str, Path], lang: str) -> list[Path]:
        lista: list[Path] = []
        if lang == IDIOMA_TRANSCRIPCION and ancla is not None:
            base = ancla.with_suffix("")
            lista += [ancla, *(base.with_suffix(e) for e in (".srt", ".tsv", ".txt"))]
        if lang in subs:
            lista.append(subs[lang])
        unicas = list(dict.fromkeys(lista))
        return sorted(unicas, key=lambda p: _ORDEN_EXT.get(p.suffix, 9))

    def _cerrar(self, r: _Registro) -> LocalVideo | None:
        carpetas = [c for c in r.carpetas if c.is_dir() and not self._ignorado(c)]
        if r.ancla is not None and not r.ancla.is_file():
            r.ancla = None
        subs = dict(r.subtitulos)
        if r.ancla is not None:
            for k, v in self._hermanos(r.ancla).items():
                subs.setdefault(k, v)
        if not subs and r.ancla is None:
            subs = self._grupo_de_subtitulos(carpetas)
        subs = {k: v for k, v in subs.items() if v.is_file()}
        if not carpetas and r.ancla is None and not subs:
            if r.youtube_id:
                self._diagnostico["sin_archivos_locales"] += 1
            return None
        if not carpetas:
            carpetas = [(r.ancla or next(iter(subs.values()))).parent]
        if r.conflictos:
            self._diagnostico["conflictos"] += 1
        transcripcion = None
        for p in self._candidatas(r.ancla, subs, IDIOMA_TRANSCRIPCION):
            if p.is_file():
                transcripcion = {
                    "tipo": p.suffix.lstrip("."),
                    "con_tiempos": p.suffix in (".srt", ".tsv"),
                    "ruta": self.relativa(p),
                }
                break
        titulo = min(r.titulos, key=lambda t: t[0])[1] if r.titulos else r.clave
        return LocalVideo(
            clave=r.ep or r.youtube_id or r.clave,
            titulo=titulo,
            carpeta=carpetas[0],
            youtube_id=r.youtube_id,
            tipo="short" if r.tipo == "short" else "largo",
            serie=r.serie or self._serie(carpetas[0]),
            extra={
                "fuentes": sorted(r.fuentes),
                "carpetas": [self.relativa(c) for c in carpetas],
                "subtitulos": {k: self.relativa(v) for k, v in sorted(subs.items())},
                "idiomas": sorted(subs),
                "ancla": self.relativa(r.ancla),
                "transcripcion": transcripcion,
                "ep": r.ep,
                "id_origen": r.id_origen,
                "conflictos": r.conflictos,
                "coincidencia_confirmada": r.confirmada,
                **r.datos,
            },
        )

    # --- ContentSource

    def find_by_youtube_id(self, vid: str) -> LocalVideo | None:
        return next((v for v in self.videos() if v.youtube_id == vid), None)

    def buscar(self, clave_o_id: str) -> LocalVideo | None:
        """Por ID de YouTube o por clave local (`EP-C1-01`, `I06`, `Video8`, `short:<id>`)."""
        videos = self.videos()
        return next((v for v in videos if v.youtube_id == clave_o_id), None) or next(
            (v for v in videos if v.clave == clave_o_id), None
        )

    def _absoluta(self, rel: str | None) -> Path | None:
        return None if rel is None else self.raiz / rel

    def subtitles(self, v: LocalVideo) -> dict[str, Path]:
        salida = {}
        for idioma, rel in (v.extra.get("subtitulos") or {}).items():
            p = self.raiz / rel
            if p.is_file():
                salida[idioma] = p
        return salida

    def transcript(self, v: LocalVideo, lang: str = "es-419") -> Transcript | None:
        ancla = self._absoluta(v.extra.get("ancla"))
        subs = {k: self.raiz / r for k, r in (v.extra.get("subtitulos") or {}).items()}
        for p in self._candidatas(ancla, subs, lang):
            try:
                if p.suffix == ".srt":
                    segs = leer_srt(p)
                elif p.suffix == ".tsv":
                    segs = leer_tsv(p)
                else:
                    texto = p.read_text(encoding="utf-8-sig", errors="replace").strip()
                    if texto:
                        return Transcript(idioma=lang, texto=texto, origen=p)
                    continue
            except OSError:
                continue  # se borró entre que se listó y se leyó
            if segs:
                texto = " ".join(s.texto for s in segs)
                return Transcript(idioma=lang, texto=texto, segmentos=tuple(segs), origen=p)
        return None

    def package(self, v: LocalVideo) -> Paquete | None:
        """El `paquete.json` de la carpeta del video, o `None` si no hay o no cumple el esquema
        (para ver por qué, `youtube_package_check`)."""
        try:
            return cargar_paquete(v.carpeta / "paquete.json")
        except ErrorYouTubeStudio:
            return None

    def thumbnails(self, v: LocalVideo) -> list[Path]:
        salida: list[Path] = []
        for rel in v.extra.get("carpetas") or [v.carpeta]:
            c = self.raiz / rel if isinstance(rel, str) else rel
            for p in [*sorted(c.glob("*")), *sorted(c.glob("thumbs/*"))] if c.is_dir() else []:
                nombre = p.name.lower()
                if p.suffix.lower() in _IMAGENES and (
                    "miniatura" in nombre or "thumb" in nombre or p.parent.name == "thumbs"
                ):
                    salida.append(p)
        return list(dict.fromkeys(salida))

    # --- única escritura: subida.json (línea E)

    def usar_seguridad(self, seguridad: Seguridad) -> None:
        """La herramienta de publicación le pasa la `Seguridad` del servidor: con ella se firman
        los tokens de confirmación y se ubica la carpeta de respaldos."""
        self.seguridad = seguridad

    def _seguridad(self) -> Seguridad:
        if self.seguridad is None:
            raise SinImplementar(
                "No hay Seguridad configurada para escribir subida.json (falta usar_seguridad). "
                "No se escribió nada."
            )
        return self.seguridad

    def ruta_subida(self, v: LocalVideo) -> Path:
        """`subida.json` en la carpeta del video. Solo dentro de la raíz y fuera de lo ignorado."""
        carpeta = v.carpeta
        if not carpeta.is_dir():
            raise ErrorDeSubida(f"La carpeta {carpeta} no existe: no hay dónde anotar la subida.")
        if (
            carpeta.is_symlink()
            or self._ignorado(carpeta.resolve())
            or not carpeta.resolve().is_relative_to(self.raiz.resolve())
        ):
            raise ErrorDeSubida(
                f"{carpeta} está fuera del repo ({self.raiz}) o en una carpeta ignorada: "
                "no escribo."
            )
        ruta = carpeta / NOMBRE_SUBIDA
        if ruta.is_symlink():
            raise ErrorDeSubida(f"{ruta} es un enlace simbólico: no lo sigo.")
        return ruta

    def leer_subida(self, v: LocalVideo) -> dict[str, Any]:
        ruta = v.carpeta / NOMBRE_SUBIDA
        if not ruta.is_file():
            return {}
        try:
            datos = json.loads(ruta.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ErrorDeSubida(f"{ruta} no se puede leer ({exc.__class__.__name__}).") from exc
        if not isinstance(datos, dict):
            raise ErrorDeSubida(f"{ruta} no tiene un objeto JSON.")
        return datos

    @staticmethod
    def combinar_subida(antes: dict[str, Any], data: dict[str, Any]) -> dict[str, Any]:
        """Lo que quedaría en subida.json: se conservan las claves que ya estaban (el formato de
        los `subir*.py`) y `subtitulos` se combina por idioma."""
        desconocidas = sorted(set(data) - CAMPOS_SUBIDA)
        if desconocidas:
            raise ErrorDeSubida(
                f"subida.json no lleva {', '.join(desconocidas)}; campos permitidos: "
                f"{', '.join(sorted(CAMPOS_SUBIDA))}."
            )
        despues = dict(antes)
        for clave, valor in data.items():
            if clave == "subtitulos" and isinstance(valor, dict):
                previos = (
                    antes.get("subtitulos") if isinstance(antes.get("subtitulos"), dict) else {}
                )
                despues["subtitulos"] = {**previos, **valor}
            elif valor is None:
                despues.pop(clave, None)
            else:
                despues[clave] = valor
        return despues

    def record_upload(
        self, v: LocalVideo, data: dict[str, Any], confirmacion: str | None = None
    ) -> VistaPreviaLocal:
        """Anota la subida en `<carpeta>/subida.json` (la única escritura en el repo).

        Sin `confirmacion` devuelve el diff y un token firmado; con el token (de un solo uso,
        15 min) respalda el archivo anterior en `secrets/respaldos/` y escribe de forma atómica.
        """
        seguridad = self._seguridad()
        ruta = self.ruta_subida(v)
        antes = self.leer_subida(v)
        despues = self.combinar_subida(antes, data)
        previa = seguridad.vista_previa(
            accion="registrar subida",
            objetivo=str(ruta),
            antes=antes,
            despues=despues,
            operaciones=[],
        )
        if confirmacion is None or previa.sin_cambios:
            return VistaPreviaLocal(
                ruta=ruta,
                cambios=previa.cambios,
                aplicado=False,
                mensaje=previa.mensaje,
                token_confirmacion=previa.token_confirmacion,
                vence_en_segundos=previa.vence_en_segundos,
            )
        if confirmacion in self._tokens_usados:
            raise ConfirmacionInvalida(
                "Ese token de confirmación ya se usó. Pedí una vista previa nueva."
            )
        seguridad.verificar_confirmacion(previa, confirmacion)
        self._tokens_usados.add(confirmacion)
        respaldo = self.guardar_subida(v, despues, antes=antes)
        return VistaPreviaLocal(
            ruta=ruta,
            cambios=previa.cambios,
            aplicado=True,
            mensaje="subida.json actualizado.",
            respaldo=respaldo,
        )

    def guardar_subida(
        self, v: LocalVideo, datos: dict[str, Any], antes: dict[str, Any] | None = None
    ) -> str | None:
        """Escribe subida.json ya confirmado: respaldo del anterior + escritura atómica.

        Solo la llaman `record_upload` (después de verificar el token) y las herramientas de
        publicación, cuya confirmación ya cubre este paso. Devuelve la ruta del respaldo.
        """
        seguridad = self._seguridad()
        ruta = self.ruta_subida(v)
        respaldo = None
        if ruta.exists():
            previo = antes if antes is not None else self.leer_subida(v)
            objetivo = str(previo.get("video") or v.youtube_id or v.carpeta.name)
            respaldo = str(guardar_respaldo(seguridad.config, objetivo, "subida_json", previo))
        texto = json.dumps(datos, ensure_ascii=False, indent=1)
        fd, temporal = tempfile.mkstemp(prefix=".subida-", suffix=".tmp", dir=ruta.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(texto)
                fh.flush()
                os.fsync(fh.fileno())
            os.chmod(temporal, 0o644)
            os.replace(temporal, ruta)
        except BaseException:
            Path(temporal).unlink(missing_ok=True)
            raise
        return respaldo


def crear(config: Config) -> FuenteHoracio:
    """Punto de entrada que usa `local.cargar_fuente`. No lee el disco."""
    return FuenteHoracio(config.ruta_fuente_local, config.fuente_local, config.ruta_cache)
