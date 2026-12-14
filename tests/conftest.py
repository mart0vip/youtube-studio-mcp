"""Fixtures comunes. Nada de red real: todo lo de Google se simula con respx."""

from __future__ import annotations

import json
import shutil
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from youtube_studio_mcp.cache import Cache
from youtube_studio_mcp.config import Config, cargar_config
from youtube_studio_mcp.quota import ContadorDeCuota
from youtube_studio_mcp.server import Contexto, crear_contexto

FIXTURES = Path(__file__).parent / "fixtures" / "base"


def fixture_json(nombre: str) -> dict:
    return json.loads((FIXTURES / nombre).read_text(encoding="utf-8"))


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def carpeta(tmp_path: Path) -> Path:
    """Carpeta de trabajo con config.toml y client secret falso."""
    (tmp_path / "secrets").mkdir()
    shutil.copy(FIXTURES / "client_secret_falso.json", tmp_path / "secrets" / "client_secret.json")
    (tmp_path / "miniaturas").mkdir()
    (tmp_path / "config.toml").write_text(
        """
[canal]
id = "UC0cTruCfd6akE5Z6h422Aqg"

[auth]
ingresos = true

[cuota]
diaria = 10000
aviso = 0.8
presupuesto_por_corrida = 9600

[miniaturas]
carpeta_permitida = "miniaturas"
""",
        encoding="utf-8",
    )
    return tmp_path


@pytest.fixture
def config(carpeta: Path) -> Config:
    return cargar_config(carpeta / "config.toml")


class RelojFijo:
    """Reloj controlable para cuota y caché."""

    def __init__(self, momento: datetime):
        self.momento = momento

    def __call__(self) -> datetime:
        return self.momento

    def epoch(self) -> float:
        return self.momento.timestamp()


@pytest.fixture
def reloj() -> RelojFijo:
    return RelojFijo(datetime(2026, 12, 13, 18, 0, tzinfo=UTC))


@pytest.fixture
def cuota(config: Config, reloj: RelojFijo) -> ContadorDeCuota:
    return ContadorDeCuota(config.ruta_cache, diaria=10000, aviso=0.8, reloj=reloj)


def escribir_token(config: Config, perfil: str, nombre_fixture: str, vence_en: float) -> Path:
    datos = fixture_json(nombre_fixture)
    datos["perfil"] = perfil
    datos["expires_at"] = vence_en
    ruta = config.ruta_token(perfil)  # type: ignore[arg-type]
    ruta.write_text(json.dumps(datos), encoding="utf-8")
    ruta.chmod(0o600)
    return ruta


@pytest.fixture
async def ctx(config: Config, cuota: ContadorDeCuota):
    http = httpx.AsyncClient()
    contexto: Contexto = crear_contexto(
        config, http=http, cuota=cuota, cache=Cache(config.ruta_cache)
    )
    yield contexto
    await http.aclose()
