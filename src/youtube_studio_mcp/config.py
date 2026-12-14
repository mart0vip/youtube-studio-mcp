"""Lectura de `config.toml`.

Orden de búsqueda del archivo:
1. La variable de entorno `YOUTUBE_STUDIO_CONFIG` (ruta al archivo).
2. `config.toml` en la carpeta raíz del repo (la que tiene `pyproject.toml`).

Si no existe ninguno se usan los valores por defecto (los mismos de `config.example.toml`) y
`Config.origen` queda en `None`. Las rutas relativas se resuelven contra la carpeta del archivo
de configuración (o la raíz del repo si no hay archivo); `~` se expande siempre.
"""

from __future__ import annotations

import os
import tomllib
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from .errores import ErrorDeConfiguracion

RAIZ_REPO = Path(__file__).resolve().parents[2]
VARIABLE_CONFIG = "YOUTUBE_STUDIO_CONFIG"

Perfil = Literal["lectura", "escritura"]


class _Seccion(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Canal(_Seccion):
    id: str = "UC0cTruCfd6akE5Z6h422Aqg"
    zona_horaria: str = "America/Argentina/Buenos_Aires"

    @field_validator("id")
    @classmethod
    def _id_de_canal(cls, valor: str) -> str:
        if not (valor.startswith("UC") and len(valor) == 24):
            raise ValueError("el ID de canal tiene que empezar con 'UC' y tener 24 caracteres")
        return valor


class Estandar(_Seccion):
    idioma_principal: str = "es-419"
    traducciones: list[str] = Field(default_factory=lambda: ["en-US", "pt-BR", "ar"])
    subtitulos: list[str] = Field(default_factory=lambda: ["es-419", "en-US", "pt-BR", "ar"])
    mismos_capitulos: bool = True


class Auth(_Seccion):
    client_secrets: str = "secrets/client_secret.json"
    token_lectura: str = "secrets/token-lectura.json"  # noqa: S105 (es una ruta)
    token_escritura: str = "secrets/token-escritura.json"  # noqa: S105
    ingresos: bool = True


class Cuota(_Seccion):
    diaria: int = Field(default=10000, gt=0)
    aviso: float = Field(default=0.8, gt=0, le=1)
    presupuesto_por_corrida: int = Field(default=9600, gt=0)


class Cache(_Seccion):
    ruta: str = "secrets/cache.sqlite"


class FuenteLocal(_Seccion):
    tipo: str = "horacio"
    raiz: str = "~/Documents/Horacio"
    # Adaptador horacio (línea C). Rutas relativas a `raiz`; las listas aceptan patrones glob.
    # Si un archivo o carpeta no existe se saltea (el dueño archiva videos en Drive y los borra).
    indice_fuentes: str = "indice/fuentes.tsv"
    indice_finalizados: str = "01_finalizados/INDICE.tsv"
    indices_youtube: list[str] = Field(
        default_factory=lambda: [
            "02_herramientas/indice_finalizados_youtube.json",
            "indice/estado-youtube-*.json",
        ]
    )
    mapa_shorts: str = "Shorts/subtitulos/mapa.json"
    subtitulos_shorts: str = "Shorts/subtitulos"
    carpetas_shorts: list[str] = Field(default_factory=lambda: ["Shorts/*/*"])
    cola_catamarca: str = "Catamarca/videos/cola.json"
    carpetas_catamarca: list[str] = Field(
        default_factory=lambda: [
            "Catamarca/videos/EP-*",
            "01_finalizados/Catamarca/EP-*",
            "01_finalizados/Catamarca/*/EP-*",
        ]
    )
    subidas: list[str] = Field(
        default_factory=lambda: [
            "*/episodios/*/subida.json",
            "01_finalizados/*/episodios/*/subida.json",
        ]
    )
    carpetas_video: list[str] = Field(default_factory=lambda: ["Video*", "Simetria"])
    ignorar: list[str] = Field(
        default_factory=lambda: [
            ".claude",
            "99_temporales",
            "_revisar",
            ".venv",
            ".git",
            "*.egg-info",
        ]
    )


class Miniaturas(_Seccion):
    carpeta_permitida: str = "~/Documents/Horacio"


class Config(_Seccion):
    canal: Canal = Field(default_factory=Canal)
    estandar: Estandar = Field(default_factory=Estandar)
    auth: Auth = Field(default_factory=Auth)
    cuota: Cuota = Field(default_factory=Cuota)
    cache: Cache = Field(default_factory=Cache)
    fuente_local: FuenteLocal = Field(default_factory=FuenteLocal)
    miniaturas: Miniaturas = Field(default_factory=Miniaturas)

    # No vienen del TOML: los completa `cargar_config`.
    origen: Path | None = Field(default=None, exclude=True)
    base: Path = Field(default=RAIZ_REPO, exclude=True)

    def ruta(self, valor: str) -> Path:
        """Resuelve una ruta del config: expande `~` y hace absolutas las relativas."""
        p = Path(valor).expanduser()
        if not p.is_absolute():
            p = self.base / p
        return p.resolve()

    # Atajos usados por el resto de la base.
    @property
    def ruta_client_secrets(self) -> Path:
        return self.ruta(self.auth.client_secrets)

    def ruta_token(self, perfil: Perfil) -> Path:
        valor = self.auth.token_lectura if perfil == "lectura" else self.auth.token_escritura
        return self.ruta(valor)

    @property
    def ruta_token_legado(self) -> Path:
        """El `secrets/token.json` del servidor original, junto a los tokens nuevos."""
        return self.ruta_token("lectura").parent / "token.json"

    @property
    def ruta_cache(self) -> Path:
        return self.ruta(self.cache.ruta)

    @property
    def ruta_carpeta_miniaturas(self) -> Path:
        return self.ruta(self.miniaturas.carpeta_permitida)

    @property
    def ruta_fuente_local(self) -> Path:
        return self.ruta(self.fuente_local.raiz)


def ubicar_config(entorno: dict[str, str] | None = None) -> Path | None:
    """Devuelve la ruta del config a usar, o `None` si no hay ninguno."""
    entorno = os.environ if entorno is None else entorno
    explicita = entorno.get(VARIABLE_CONFIG)
    if explicita:
        p = Path(explicita).expanduser().resolve()
        if not p.is_file():
            raise ErrorDeConfiguracion(
                f"{VARIABLE_CONFIG} apunta a {p}, pero ese archivo no existe."
            )
        return p
    candidato = RAIZ_REPO / "config.toml"
    return candidato if candidato.is_file() else None


def cargar_config(ruta: Path | None = None, *, entorno: dict[str, str] | None = None) -> Config:
    """Carga y valida la configuración. Sin archivo, devuelve los valores por defecto."""
    if ruta is None:
        ruta = ubicar_config(entorno)
    if ruta is None:
        return Config()
    try:
        with ruta.open("rb") as fh:
            datos = tomllib.load(fh)
    except tomllib.TOMLDecodeError as exc:
        raise ErrorDeConfiguracion(f"{ruta} no es TOML válido: {exc}") from exc
    try:
        config = Config.model_validate(datos)
    except ValidationError as exc:
        detalles = "; ".join(
            f"{'.'.join(str(p) for p in e['loc'])}: {e['msg']}" for e in exc.errors()
        )
        raise ErrorDeConfiguracion(f"{ruta} tiene valores inválidos: {detalles}") from exc
    config.origen = ruta.resolve()
    config.base = ruta.resolve().parent
    return config
